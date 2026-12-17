# GCD 流程示例

## 安装

请确保已按 **[README](../../../README.cn.md#安装)** 中的说明安装 ECC。

## 使用示例

完整示例代码见：**[ics55flow.py](ics55flow.py)**。

我们可以直接运行示例：

```bash
python3 docs/examples/gcd/ics55flow.py
```

## 详细解释

开始之前，我们需要先设置工作空间。下面的代码片段展示了如何使用 [ICS55 PDK](https://github.com/openecos-projects/icsprout55-pdk) 为 GCD 示例生成参数：

```python
from chipcompiler.data import get_pdk
from chipcompiler.data import get_design_parameters

# 设置路径
workspace_dir = "./gcd_workspace"
input_verilog = "./docs/examples/gcd/gcd.v"

# 加载 PDK 和设计参数
# 将 ECC_PDK_ROOT 指向已解包并包含 Liberty 和 GDS 的 ICS55 PDK 目录。
pdk = get_pdk("ics55")
parameters = get_design_parameters("ics55", "gcd")
```

使用下面的 Python 代码生成工作空间：

```python
from chipcompiler.data import create_workspace, get_pdk, StepEnum, StateEnum

workspace = create_workspace(
    directory=workspace_dir,
    origin_def="",
    origin_verilog=input_verilog,
    pdk=pdk,
    parameters=parameters,
)
# 使用 `load_workspace` 从已有工作空间恢复
# workspace = load_workspace(directory=workspace_dir)
```

添加步骤并调用下文的 `create_step_workspaces()` 后，单 RTL 文件工作区的目录结构如下。`create_workspace` 会将 RTL 文件按 basename 复制到 `origin/`，
不会隐式创建 `origin/rtl/`。这与 `ecc init` 创建的项目源文件布局不同；项目
目录仍然包含 `<project>/rtl/`。

```
gcd_workspace/
├── home/
│   ├── flow.json          # 流程状态文件
│   ├── params.toml        # 工作区配置文件（设计参数、流程目标）
│   └── checklist.json     # 检查清单状态
├── 06_cts_ecc                # CTS 步骤工作空间
│   ├── analysis    # 从指标数据中提取的分析数据文件
│   ├── data        # 步骤生成的数据文件
│   ├── feature     # 指标数据特征文件
│   ├── log         # 各步骤日志文件
│   ├── output      # 输出产物
│   ├── report      # 步骤生成的报告
│   └── script      # 步骤脚本
├── config/                # 工作区级工具配置文件
├── 09_filler_ecc
│   ...
│   └── script
├── 07_legalization_dreamplace
│   ...
│   └── script
├── log
│   └── gcd.xxxx-01-22_16-05-25 # 全局日志文件
├── 03_macro_placement_ecc
│   ...
│   └── script
├── origin
│   ├── pre_CTS/
│   ├── post_CTS/
│   └── gcd.v              # RTL 源文件
├── 05_placement_dreamplace
│   ...
│   └── script
├── 04_post_floorplan_ecc
│   ...
│   └── script
├── 02_pre_floorplan_ecc
│   ...
│   └── script
├── 08_routing_ecc
│   ...
│   └── script
└── 01_synthesis_yosys
    ...
    └── script
```

然后可以按如下方式设置流程引擎、添加步骤、创建步骤工作空间并运行：
```python
from chipcompiler.data import StepEnum, StateEnum
from chipcompiler.engine import EngineFlow

engine_flow = EngineFlow(workspace=workspace)
if not engine_flow.has_init():
    # 使用 `add_step` 将步骤加入流程
    engine_flow.add_step(step=StepEnum.SYNTHESIS, tool="yosys", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.PRE_FLOORPLAN, tool="ecc", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.MACRO_PLACEMENT, tool="ecc", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.POST_FLOORPLAN, tool="ecc", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.PLACEMENT, tool="dreamplace", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.CTS, tool="ecc", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.LEGALIZATION, tool="dreamplace", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.ROUTING, tool="ecc", state=StateEnum.Unstart)
    engine_flow.add_step(step=StepEnum.FILLER, tool="ecc", state=StateEnum.Unstart)

# 创建步骤工作空间并运行
engine_flow.create_step_workspaces()
if not engine_flow.run_steps():
    raise SystemExit(1)
```

定义的流程如下：

```mermaid
graph LR
    A[synthesis<br/>Yosys] --> B[pre_floorplan<br/>ECC-Tools]
    B --> C[macro_placement<br/>ECC-Tools]
    C --> D[post_floorplan<br/>ECC-Tools]
    D --> E[placement<br/>DreamPlace]
    E --> F[cts<br/>ECC-Tools]
    F --> G[legalization<br/>DreamPlace]
    G --> H[routing<br/>ECC-Tools]
    H --> I[filler<br/>ECC-Tools]
```

本例中，`macro_placement` 是第 03 步，工具为 `ecc`。若像教程那样插入 `lec@synthesis`，
该步骤的目录为 `04_macro_placement_ecc/`。GCD 没有硬宏。对于含硬宏的设计，默认使用原生
C++ iFP 在 CPU 上进行考虑设计规则（DRC）的解析式摆放，无需 GPU 或 DreamPlace。
设置 `macro.engine = "dreamplace"` 可选用 DreamPlace 引擎。通过 `ecc macro`、Chip Viewer 或 `ecc.toml`
设置的 `macro.placements` 非空时，ECC 跳过自动摆放，`post_floorplan` 使用配置的
halo 和阻挡设置。本例的标准单元布局和合法化使用 DreamPlace。

随后流程引擎会按顺序执行各步骤，你可以在每个步骤工作空间中查看日志和输出结果。

此示例显式定义了到 filler 为止的自定义流程。完整默认 `rtl2gds` 预设会继续
执行 `lvs → drc → antenna_check → post_route_lec → rcx → sta → power_analysis → emir → harden`。
天线步骤只检查和报告，请结合 `antenna_check_ecc/report/antenna_check.rpt` 与原生日志
确认规则覆盖情况。
运行 EMIR 前需填写 `config/emir_ecc.json` 中的工艺文件路径。
已有自定义流程仍保留显式指定的顺序。

## 使用 Filelist

除了指定单个 RTL 文件，你还可以使用 **filelist** 来指定多个源文件和包含目录。这对于包含多个 RTL 模块的复杂项目非常有用。

### Filelist 格式

Filelist 是一个文本文件（通常使用 `.f` 扩展名），用于指定综合时所需的多个 RTL 源文件和包含目录。

示例 `filelist.f`：
```
# RTL 源文件
rtl/gcd.v
rtl/gcd_pkg.v
rtl/utils.v

# Verilog `include 指令使用的包含目录（.vh 头文件）
+incdir+rtl/include
+incdir+rtl/common

# 包含空格的路径需要用引号
"rtl/special modules/module.v"
```

**支持的解析语法：**
- **多个源文件**：每个 `.v` 文件单独占一行
- **注释**：使用 `#` 或 `//` 表示整行或行内注释
- **包含目录**：`+incdir+<路径>` - 将这些目录中的所有文件复制到工作空间
- **引号路径**：支持包含空格的路径：`"path with spaces/file.v"`
- **相对/绝对路径**：都支持；绝对源文件路径会按 basename 重新安放，同名文件会消歧
- **嵌套结构**：保留相对条目中的目录层次；ECC 不会隐式添加 `rtl/` 目录

### 使用 Filelist 创建工作空间

创建工作空间时使用 `input_filelist` 参数：

```python
from chipcompiler.data import create_workspace, get_pdk
from chipcompiler.data import get_design_parameters

# 设置路径
workspace_dir = "./gcd_workspace_with_filelist"
input_filelist = "./docs/examples/gcd/filelist.f"

# 加载 PDK 和设计参数
pdk = get_pdk("ics55")
parameters = get_design_parameters("ics55", "gcd")

# 使用 filelist 创建工作空间
workspace = create_workspace(
    directory=workspace_dir,
    origin_def="",
    origin_verilog="",  # 使用 filelist 时不需要
    pdk=pdk,
    parameters=parameters,
    input_filelist=input_filelist,  # 提供 filelist 而不是单个文件
)
```

当你提供 filelist 时，filelist 中引用的文件会被处理如下：
1. **文件复制**：filelist 中引用的所有文件会自动复制到工作空间
2. **包含目录**：`+incdir+` 目录中的文件也会被复制
3. **目录结构**：保留相对条目路径；裸文件名和绝对源文件路径会直接安放在 `origin/` 下
4. **去重**：同时出现在 filelist 和 `+incdir+` 中的文件只会被复制一次

复制的文件会按照 filelist 条目路径组织在 `workspace/origin/` 中。随附示例使用
裸条目 `gcd.v`，因此 RTL 文件直接位于 `origin/` 下：
```
gcd_workspace_with_filelist/
├── origin/
│   ├── filelist.f        # 复制的 filelist
│   ├── gcd.v             # filelist 中引用的 RTL 源文件
│   ├── pre_CTS/
│   └── post_CTS/
└── ...
```

`+incdir+` 目录中的所有文件（通常是 `.vh` 头文件）都会被复制到工作空间，使 Verilog 综合工具能够解析 `include 语句而无需修改路径。
